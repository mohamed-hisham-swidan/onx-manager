import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, waitFor } from "@testing-library/react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { CreateServerPage } from "./CreateServerPage";
import { ApiError } from "@/services/api";
import * as localModpackPreview from "@/server_manager/utils/parseLocalModpackPreview";
import type { HostResourceBudget } from "@/types";
import { useProvisionProgressStore } from "@/stores/provisionProgressStore";

const listSoftwareMock = vi.fn();
const listSoftwareVersionsMock = vi.fn();
const getAvailablePortMock = vi.fn();
const listServersMock = vi.fn().mockResolvedValue([]);
const searchMarketplaceGlobalMock = vi.fn().mockResolvedValue({
  items: [],
  total_hits: 0,
  offset: 0,
  limit: 12,
});
const installFromMarketplaceMock = vi.fn().mockResolvedValue({
  plugin_id: "pl-1",
  version: "1.0.0",
  filename: "pl-1.jar",
  source: "modrinth",
  notice: "",
  notice_kind: "",
});
const getMarketplaceProjectVersionsMock = vi.fn().mockResolvedValue({
  project_id: "",
  versions: [],
  selected: null,
  notice: "",
  notice_kind: "",
  total: 0,
});
const inspectModpackMock = vi.fn().mockResolvedValue({
  server_id: "srv-modpack-1",
  staged_pack_id: "staged-1",
  source: "modrinth",
  mc_version: "1.21.1",
  loader_id: "fabric",
  loader_version: "0.16.5",
  has_unresolved_blockers: false,
  plan: {
    source: "modrinth",
    mc_version: "1.21.1",
    loader_id: "fabric",
    loader_version: "0.16.5",
    version_label: "FO 5.11.0",
    files: [],
    overrides: [],
    manual_blockers: [],
    skipped_client_files: [],
    skipped_client_override_jars: [],
    skipped_optional_files: [],
    warnings: [],
    has_unresolved_blockers: false,
  },
});
const installModpackMock = vi.fn().mockResolvedValue({
  server_id: "srv-modpack-1",
  upgrade_id: "staged-1",
  status: "confirmed",
  mc_version: "1.21.1",
  loader_id: "fabric",
  loader_version: "0.16.5",
  lec_key: null,
  files_installed: 0,
  base_overrides_count: 0,
  commit_sha: null,
  operation_id: null,
});
const healthMock = vi.fn().mockResolvedValue({ docker: true });
const getSetupStatusMock = vi.fn().mockResolvedValue({ advanced_mode_enabled: false });
const mutateAsyncMock = vi.fn().mockResolvedValue({ server_id: "new-srv" });
const createServerBranchMock = vi.fn().mockResolvedValue({ name: "setup-initial-addons" });
const createServerCommitMock = vi.fn().mockResolvedValue({ commit_id: "c1" });
const mergeServerCommitsMock = vi.fn().mockResolvedValue({ commit_id: "m1" });
const getSetupOperation = vi.fn();
const deleteServerBranchMock = vi.fn().mockResolvedValue({ status: "deleted" });

vi.mock("@/services/api", async () => {
  const actual = await importActualHelper();
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      listSoftware: listSoftwareMock,
      listSoftwareVersions: listSoftwareVersionsMock,
      getAvailablePort: getAvailablePortMock,
      listServers: listServersMock,
      searchMarketplaceGlobal: searchMarketplaceGlobalMock,
      getMarketplaceProjectVersions: getMarketplaceProjectVersionsMock,
      inspectModpack: inspectModpackMock,
      installModpack: installModpackMock,
      installFromMarketplace: installFromMarketplaceMock,
      createServerBranch: createServerBranchMock,
      createServerCommit: createServerCommitMock,
      mergeServerCommits: mergeServerCommitsMock,
    getOperation: getSetupOperation,
      deleteServerBranch: deleteServerBranchMock,
      health: healthMock,
      getSetupStatus: getSetupStatusMock,
    }),
  };
});

async function importActualHelper() {
  return await vi.importActual<typeof import("@/services/api")>("@/services/api");
}

vi.mock("@/server_manager/hooks/useServers", () => ({
  useCreateServer: vi.fn(() => ({ mutateAsync: mutateAsyncMock, isPending: false })),
}));

function renderPage(qc = new QueryClient()) {
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <CreateServerPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("CreateServerPage version step", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "vanilla", name: "Vanilla", description: "Official" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue([]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: false });
  });

  it("shows a distinct error message when the versions fetch fails and allows retrying", async () => {
    listSoftwareVersionsMock
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce(["1.21.4", "1.21.1"]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));

    expect(
      await screen.findByText(/Failed to load versions — try again/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("No versions available.")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Try Again/i }));
    expect(await screen.findByRole("button", { name: "1.21.4" })).toBeInTheDocument();
  });

  it("shows the empty message only when versions are genuinely empty", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));

    expect(await screen.findByText("No versions available.")).toBeInTheDocument();
    expect(screen.queryByText(/Failed to load versions/i)).not.toBeInTheDocument();
  });

  it("shows the NEW software's versions even when a previous fetch resolves late", async () => {
    listSoftwareMock.mockResolvedValue([
      { type: "vanilla", name: "Vanilla", description: "Official" },
      { type: "paper", name: "Paper", description: "Optimized" },
    ]);
    let resolveVanilla: (v: string[]) => void = () => {};
    listSoftwareVersionsMock.mockImplementation((softwareType: string) => {
      if (softwareType === "vanilla") {
        return new Promise((resolve) => {
          resolveVanilla = (v) => resolve(v);
        });
      }
      return Promise.resolve(["1.21.4", "1.21.1"]);
    });

    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    // vanilla fetch is still pending; go back and pick a different software
    await user.click(await screen.findByRole("button", { name: "Back" }));
    await user.click(await screen.findByRole("button", { name: /Paper/i }));

    await screen.findByText("1.21.4");
    // now the stale vanilla response resolves late — it must NOT stick the UI in "Loading..."
    resolveVanilla(["1.21.4", "1.21.1"]);

    await waitFor(() => {
      expect(screen.queryByText("Loading versions...")).not.toBeInTheDocument();
    });
    expect(screen.getByText("1.21.4")).toBeInTheDocument();
  });
});

describe("CreateServerPage Forge version picker", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "forge", name: "Forge", description: "Mod loader" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue([
      "1.20.1",
      "1.20",
      "1.19.4",
      "1.19.2",
      "1.18.2",
      "1.17.1",
    ]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
  });

  it("renders standard Main Versions / All Versions grid for Forge with no Legacy Forge toggle", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /^Forge/i }));

    expect(await screen.findByText("1.20.1")).toBeInTheDocument();
    expect(screen.getByText("1.19.4")).toBeInTheDocument();
    expect(screen.getByText("1.18.2")).toBeInTheDocument();
    expect(screen.getByText("1.17.1")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Main Versions/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /All Versions/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Modern Forge/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Legacy Forge/i })).not.toBeInTheDocument();
  });

  it("does not render a Forge Edition row on the review step", async () => {
    listSoftwareVersionsMock.mockResolvedValue(["1.20.1", "1.19.4", "1.17.1"]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /^Forge/i }));
    await user.click(await screen.findByRole("button", { name: "1.20.1" }));

    const nameInput = await screen.findByPlaceholderText("Server");
    await user.clear(nameInput);
    await user.type(nameInput, "Forge Server");
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));

    expect(await screen.findByText("Review & Create")).toBeInTheDocument();
    expect(screen.queryByText("Forge Edition")).not.toBeInTheDocument();
    expect(screen.queryByText(/Modern Forge/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Legacy Forge/i)).not.toBeInTheDocument();
  });
});

describe("CreateServerPage NeoForge flow", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "neoforge", name: "NeoForge", description: "Modern mod loader" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue([
      "1.21.1",
      "1.20.4",
      "1.20.1",
    ]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
  });

  it("shows all NeoForge Minecraft versions and allows selection", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /NeoForge/i }));

    expect(await screen.findByText("1.21.1")).toBeInTheDocument();
    expect(screen.getByText("1.20.4")).toBeInTheDocument();
    expect(screen.getByText("1.20.1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Modern Forge/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Legacy Forge/i })).not.toBeInTheDocument();

    await user.click(screen.getByText("1.21.1"));
    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
  });
});

describe("CreateServerPage Configuration step", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "paper", name: "Paper", description: "High performance server" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.21.1"]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
  });

  it("supports RAM presets including 512 MB to 128 GB, 512 MB steppers, and free numeric typing", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();

    // Presets exist
    expect(screen.getByRole("button", { name: "32 GB" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "64 GB" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "128 GB" })).toBeInTheDocument();

    // Click 32 GB preset
    await user.click(screen.getByRole("button", { name: "32 GB" }));
    const minRamInput = screen.getByPlaceholderText("1024") as HTMLInputElement;
    const maxRamInput = screen.getByPlaceholderText("2048") as HTMLInputElement;
    expect(minRamInput.value).toBe("16384");
    expect(maxRamInput.value).toBe("32768");

    // Click 512 MB preset
    const preset512 = screen.getByRole("button", { name: "512 MB" });
    await user.click(preset512);
    expect(minRamInput.value).toBe("512");
    expect(maxRamInput.value).toBe("512");

    // Click +512 stepper button on Max RAM
    const increaseMaxRam = screen.getByRole("button", { name: /Increase Max RAM by 512 MB/i });
    await user.click(increaseMaxRam);
    expect(maxRamInput.value).toBe("1024");

    // Click -512 stepper button on Max RAM
    const decreaseMaxRam = screen.getByRole("button", { name: /Decrease Max RAM by 512 MB/i });
    await user.click(decreaseMaxRam);
    expect(maxRamInput.value).toBe("512");

    // Clear and type freely without snapping to default
    await user.clear(minRamInput);
    expect(minRamInput.value).toBe("");
    await user.type(minRamInput, "768");
    expect(minRamInput.value).toBe("768");

    // Clear and type port freely
    const portInput = screen.getByPlaceholderText("25565") as HTMLInputElement;
    await user.clear(portInput);
    expect(portInput.value).toBe("");
    await user.type(portInput, "25570");
    expect(portInput.value).toBe("25570");
  });

  it("shows a Docker warning instead of a runtime selector when docker is not available", async () => {
    healthMock.mockResolvedValue({ docker: false });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    expect(screen.queryByText("Server Runtime")).not.toBeInTheDocument();
    expect(screen.queryByTestId("docker-provider-card")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Docker Container/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Host Process/i })).not.toBeInTheDocument();
    const warning = await screen.findByTestId("docker-unavailable-warning");
    expect(warning).toHaveTextContent(/Docker must be running/i);
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("creates with the docker provider without a runtime selector when docker is ready", async () => {
    healthMock.mockResolvedValue({ docker: true });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    await screen.findByPlaceholderText("Server");
    expect(screen.queryByText("Server Runtime")).not.toBeInTheDocument();
    expect(screen.queryByTestId("docker-provider-card")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Docker Container/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId("docker-unavailable-warning")).not.toBeInTheDocument();

    const nameInput = screen.getByPlaceholderText("Server");
    await user.clear(nameInput);
    await user.type(nameInput, "Dockerized Server");

    // Next to Properties
    await user.click(screen.getByRole("button", { name: "Next" }));
    // Next to Plugins
    await user.click(screen.getByRole("button", { name: "Next" }));
    // Next to Review
    await user.click(screen.getByRole("button", { name: "Next" }));

    // Review step carries no runtime selector summary
    expect(await screen.findByText("Review & Create")).toBeInTheDocument();
    expect(screen.queryByText("Docker Container")).not.toBeInTheDocument();
    expect(screen.queryByText("Server Runtime")).not.toBeInTheDocument();
    expect(screen.getByText("Mode")).toBeInTheDocument();
    expect(screen.getByText("Simple")).toBeInTheDocument();

    // Click Create Server
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    expect(mutateAsyncMock).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Dockerized Server",
        provider: "docker",
        mode: "simple",
      })
    );
  });

  it("removes Host Process and sends provider docker by default", async () => {
    healthMock.mockResolvedValue({ docker: true });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    await screen.findByPlaceholderText("Server");
    expect(screen.queryByText("Server Runtime")).not.toBeInTheDocument();
    expect(screen.queryByTestId("docker-provider-card")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Host Process/i })).not.toBeInTheDocument();

    const nameInput = screen.getByPlaceholderText("Server");
    await user.clear(nameInput);
    await user.type(nameInput, "Docker Only Server");

    // Next to Properties
    await user.click(screen.getByRole("button", { name: "Next" }));
    // Next to Plugins
    await user.click(screen.getByRole("button", { name: "Next" }));
    // Next to Review
    await user.click(screen.getByRole("button", { name: "Next" }));

    expect(await screen.findByText("Review & Create")).toBeInTheDocument();
    expect(screen.queryByText("Docker Container")).not.toBeInTheDocument();
    expect(screen.queryByText("Host Process")).not.toBeInTheDocument();
    expect(screen.getByText("Mode")).toBeInTheDocument();
    expect(screen.getByText("Simple")).toBeInTheDocument();

    // Click Create Server without toggling the provider
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    expect(mutateAsyncMock).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Docker Only Server",
        provider: "docker",
        mode: "simple",
      })
    );
  });

  it("renders Simple mode chooser and does not render Advanced mode in Configuration step", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
    expect(screen.getByText("Server Mode")).toBeInTheDocument();
    expect(screen.getByTestId("server-mode-simple")).toBeInTheDocument();
    expect(screen.queryByTestId("server-mode-advanced")).not.toBeInTheDocument();
  });
});

describe("CreateServerPage error handling", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "paper", name: "Paper", description: "High performance server" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.21.1"]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
    healthMock.mockResolvedValue({ docker: true });
  });

  it("maps INFRASTRUCTURE_ERROR timeout to user-friendly download timeout message", async () => {
    const errorUrl = "https://fill-data.papermc.io/v1/objects/123/paper.jar";
    mutateAsyncMock.mockRejectedValue(
      new ApiError(503, "INFRASTRUCTURE_ERROR", `Download timed out for ${errorUrl}`, {
        url: errorUrl,
        timeout_seconds: 30,
      }),
    );
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    const errNameInput = screen.getByPlaceholderText("Server");
    await user.clear(errNameInput);
    await user.type(errNameInput, "Paper Test");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    expect(
      await screen.findByText(
        "Failed to download server software (paper 1.21.1): the download timed out. " +
          "Please check your network connection or try again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/fill-data\.papermc\.io/)).not.toBeInTheDocument();
  });

  it("maps INFRASTRUCTURE_ERROR download failed to remote server error message", async () => {
    const errorUrl = "https://fill-data.papermc.io/v1/objects/123/paper.jar";
    mutateAsyncMock.mockRejectedValue(
      new ApiError(503, "INFRASTRUCTURE_ERROR", `Download failed for ${errorUrl}`, {
        url: errorUrl,
      }),
    );
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    const dlErrInput = screen.getByPlaceholderText("Server");
    await user.clear(dlErrInput);
    await user.type(dlErrInput, "Paper Test");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    expect(
      await screen.findByText(
        "Failed to download server software (paper 1.21.1). The remote download server " +
          "returned an error. Please try again later or select another version.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/fill-data\.papermc\.io/)).not.toBeInTheDocument();
  });
});

describe("CreateServerPage advanced mode flag gating", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "vanilla", name: "Vanilla", description: "Official" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.20.4"]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
  });

  it("calls getSetupStatus once on mount and shows Advanced card when advanced_mode_enabled is true", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.20.4" }));

    expect(await screen.findByTestId("server-mode-advanced")).toBeInTheDocument();
    expect(getSetupStatusMock).toHaveBeenCalledTimes(1);
  });

  it("does not show Advanced card when advanced_mode_enabled is false", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: false });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.20.4" }));

    expect(await screen.findByTestId("server-mode-simple")).toBeInTheDocument();
    expect(screen.queryByTestId("server-mode-advanced")).not.toBeInTheDocument();
  });

  it("does not show Advanced card when advanced_mode_enabled is omitted from status", async () => {
    getSetupStatusMock.mockResolvedValue({ initialized: true, access_mode: "LOCAL" });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.20.4" }));

    expect(await screen.findByTestId("server-mode-simple")).toBeInTheDocument();
    expect(screen.queryByTestId("server-mode-advanced")).not.toBeInTheDocument();
  });

  it("does not show Advanced card when getSetupStatus rejects and wizard still works", async () => {
    getSetupStatusMock.mockRejectedValue(new Error("Network failure"));
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.20.4" }));

    expect(await screen.findByTestId("server-mode-simple")).toBeInTheDocument();
    expect(screen.queryByTestId("server-mode-advanced")).not.toBeInTheDocument();

    const fallbackInput = screen.getByPlaceholderText("Server");
    await user.clear(fallbackInput);
    await user.type(fallbackInput, "Test Server");
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Game Properties")).toBeInTheDocument();
  });
});

describe("CreateServerPage mandatory Modpack creation flow", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "vanilla", name: "Vanilla", description: "Official" },
      { type: "paper", name: "Paper", description: "High performance" },
      { type: "fabric", name: "Fabric", description: "Lightweight mod loader" },
      { type: "neoforge", name: "NeoForge", description: "Modern mod loader" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.21.1"]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
    healthMock.mockResolvedValue({ docker: true });
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    mutateAsyncMock.mockResolvedValue({ server_id: "srv-modpack-1" });
    searchMarketplaceGlobalMock.mockResolvedValue({
      items: [
        {
          project_id: "pack-fo",
          slug: "fabulously-optimized",
          title: "Fabulously Optimized",
          description: "Fast Fabric modpack",
          author: "robotkoer",
          project_types: ["modpack"],
          downloads: 500000,
          follows: 12000,
          icon_url: "",
          latest_version_id: "ver-fo-21",
          categories: ["fabric"],
          loaders: ["fabric"],
        },
      ],
      total_hits: 1,
      offset: 0,
      limit: 12,
    });
    getMarketplaceProjectVersionsMock.mockResolvedValue({
      project_id: "pack-fo",
      versions: [
        {
          version_id: "ver-fo-21",
          project_id: "pack-fo",
          name: "FO 5.11.0",
          version_number: "5.11.0",
          game_versions: ["1.21.1"],
          loaders: ["fabric"],
          files: [
            {
              url: "https://cdn.modrinth.com/fo.mrpack",
              filename: "fo-5.11.0.mrpack",
              size_bytes: 204800,
              sha1: "a",
              sha512: "b",
              primary: true,
            },
          ],
          dependencies: [],
          version_type: "release",
        },
      ],
      selected: null,
      notice: "",
      notice_kind: "",
      total: 1,
    });
  });

  it("disables Modpack creation card and shows v0.1.2 hint on native Windows (advanced_mode_enabled: false)", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: false });
    renderPage();

    const modpackCard = await screen.findByTestId("software-card-modpack");
    await waitFor(() => expect(modpackCard).toBeDisabled());
    expect(screen.getByTestId("create-modpack-windows-hint")).toHaveTextContent("v0.1.2");
  });

  it("standard Fabric Step 5 (AddonsStep) has no Include Modpack toggle card", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Fabric/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    expect(screen.getByPlaceholderText("1024")).toHaveValue(1024);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(2048);
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));
    expect(screen.getByRole("textbox", { name: "MOTD" })).toHaveValue("A Minecraft Server");
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));

    expect(await screen.findByText("Browse Mods (Optional)")).toBeInTheDocument();
    expect(screen.queryByTestId("addons-modpack-toggle")).not.toBeInTheDocument();
  });

  it("enforces mandatory Modpack selection, auto-fills loader + MC, and auto-inspects post-create", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByTestId("software-card-modpack"));
    expect(await screen.findByText("Choose Modpack")).toBeInTheDocument();
    expect(screen.getByTestId("modpack-step-continue-btn")).toBeDisabled();

    await user.click(await screen.findByTestId("modpack-card-pack-fo"));
    await user.click(await screen.findByTestId("modpack-version-row-ver-fo-21"));

    expect(await screen.findByTestId("selected-modpack-summary")).toBeInTheDocument();
    expect(screen.getByTestId("modpack-step-continue-btn")).toBeEnabled();
    await user.click(screen.getByTestId("modpack-step-continue-btn"));

    // Configuration step -> Properties -> Review
    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Server Name" })).toHaveValue("Server");
    expect(screen.getByPlaceholderText("1024")).toHaveValue(4096);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(6144);
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    const motd = screen.getByRole("textbox", { name: "MOTD" });
    expect(motd).toHaveValue("Fabulously Optimized");
    await user.clear(motd);
    await user.type(motd, "Welcome to our modded world!");
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));

    expect(await screen.findByTestId("review-selected-modpack")).toHaveTextContent(
      "Fabulously Optimized",
    );
    await user.click(screen.getByRole("button", { name: "Create Server" }));
    expect(mutateAsyncMock).toHaveBeenCalledWith(expect.objectContaining({
      name: "Server",
      min_memory_mb: 4096,
      max_memory_mb: 6144,
      motd: "Welcome to our modded world!",
    }));

    expect(await screen.findByTestId("open-modpack-installer-btn")).toBeInTheDocument();
    expect(
      await screen.findByRole("dialog", { name: "Install Modpack" }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(inspectModpackMock).toHaveBeenCalledWith(
        "srv-modpack-1",
        { modrinthVersionId: "ver-fo-21", modrinthProjectId: "pack-fo" },
        expect.any(Object),
      ),
    );
  });

  it("uses standard auto-numbering and modpack defaults for a Marketplace preselection", async () => {
    listServersMock.mockResolvedValueOnce([{ name: "Server" }, { name: "Server 2" }]);
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter
          initialEntries={[
            {
              pathname: "/servers/create",
              state: {
                preselectedModpack: {
                  source: "modrinth",
                  projectId: "pack-fo",
                  versionId: "ver-fo-21",
                  title: "Fabulously Optimized",
                  versionNumber: "5.11.0",
                  iconUrl: null,
                  loader: "fabric",
                  minecraftVersion: "1.21.1",
                },
              },
            },
          ]}
        >
          <CreateServerPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: "Server Name" })).toHaveValue("Server 3"),
    );
    expect(screen.getByPlaceholderText("1024")).toHaveValue(4096);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(6144);
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByRole("textbox", { name: "MOTD" })).toHaveValue("Fabulously Optimized");
  });

  it("uses a local archive's preview title without replacing the edited server name", async () => {
    const preview = vi.spyOn(localModpackPreview, "parseLocalModpackPreview").mockResolvedValueOnce({
      name: "My Local Pack",
      format: "mrpack",
      loader: "fabric",
      minecraftVersion: "1.21.1",
    });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    const name = screen.getByRole("textbox", { name: "Server Name" });
    await user.clear(name);
    await user.type(name, "Friends' Server");
    await user.click(screen.getByRole("button", { name: "4 GB" }));
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByTestId("software-card-modpack"));
    await user.click(screen.getByRole("tab", { name: /Local File/ }));
    await user.upload(screen.getByTestId("modpack-file-input"), new File(["archive"], "local.mrpack"));
    await screen.findByText("My Local Pack");
    await user.click(screen.getByTestId("modpack-step-continue-btn"));
    preview.mockRestore();

    expect(screen.getByRole("textbox", { name: "Server Name" })).toHaveValue("Friends' Server");
    expect(screen.getByPlaceholderText("1024")).toHaveValue(2048);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(4096);
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByRole("textbox", { name: "MOTD" })).toHaveValue("My Local Pack");
  });

  it("clamps automatic RAM to the host ceiling but preserves a custom range across modes", async () => {
    const budget: HostResourceBudget = {
      total_ram_mb: 6144,
      os_reserve_ram_mb: 3072,
      allocatable_ram_mb: 3072,
      allocated_ram_mb: 1024,
      available_ram_mb: 2048,
      total_cpus: 4,
      reserved_cpus: 1,
      allocatable_cpus: 3,
      allocated_cpus: 1,
      available_cpus: 2,
      profile: "local",
      ram_reserve_override_mb: 0,
      cpu_reserve_override: 0,
      allocations: [],
    };
    const qc = new QueryClient();
    const user = userEvent.setup();
    renderPage(qc);

    await user.click(await screen.findByTestId("software-card-modpack"));
    await user.click(await screen.findByTestId("modpack-card-pack-fo"));
    await user.click(await screen.findByTestId("modpack-version-row-ver-fo-21"));
    await user.click(screen.getByTestId("modpack-step-continue-btn"));
    qc.setQueryData(["hostResources"], budget);

    await waitFor(() => expect(screen.getByPlaceholderText("1024")).toHaveValue(2048));
    expect(screen.getByPlaceholderText("2048")).toHaveValue(2048);
    expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();
    // The host budget widget is not rendered on the configuration step
    // (its ceiling still clamps automatic RAM above).
    expect(screen.queryByRole("region", { name: "Host Resource Budget" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Host Resource Budget|Desktop Safe Reserve/i)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Decrease Min RAM by 512 MB" }));
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByTestId("modpack-step-continue-btn"));
    expect(screen.getByPlaceholderText("1024")).toHaveValue(1536);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(2048);

    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(screen.getByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    expect(screen.getByPlaceholderText("1024")).toHaveValue(1536);
    expect(screen.getByPlaceholderText("2048")).toHaveValue(2048);
  });
  async function driveAdvancedModpackToInstall(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByTestId("software-card-modpack"));
    await user.click(await screen.findByTestId("modpack-card-pack-fo"));
    await user.click(await screen.findByTestId("modpack-version-row-ver-fo-21"));
    await user.click(screen.getByTestId("modpack-step-continue-btn"));

    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
    await user.click(await screen.findByTestId("server-mode-advanced"));
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));

    expect(await screen.findByText("Review & Create")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    await waitFor(() =>
      expect(createServerBranchMock).toHaveBeenCalledWith("srv-modpack-1", {
        name: "modpack-setup",
      }),
    );
    await waitFor(() => expect(inspectModpackMock).toHaveBeenCalled());
    await user.click(await screen.findByTestId("confirm-install-modpack-btn"));
  }

  it("auto-merges modpack-setup into main and deletes the temp branch after advanced install", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    const user = userEvent.setup();
    renderPage();

    await driveAdvancedModpackToInstall(user);

    await waitFor(() => {
      expect(installModpackMock).toHaveBeenCalled();
      expect(mergeServerCommitsMock).toHaveBeenCalledWith(
        "srv-modpack-1",
        expect.objectContaining({
          target_branch_name: "main",
          source_branch_name: "modpack-setup",
          environment_choice: "source",
          force: true,
          force_bypass_protection: true,
        }),
      );
      expect(deleteServerBranchMock).toHaveBeenCalledWith("srv-modpack-1", "modpack-setup");
    });
    expect(await screen.findByText("Server & Modpack Ready")).toBeInTheDocument();
  });

  it("shows a recoverable finalize error with retry when the advanced auto-merge fails", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    mergeServerCommitsMock.mockRejectedValueOnce(new Error("merge exploded"));
    const user = userEvent.setup();
    renderPage();

    await driveAdvancedModpackToInstall(user);

    expect(await screen.findByTestId("modpack-finalize-error")).toHaveTextContent(
      /merge exploded/i,
    );
    await user.click(screen.getByTestId("retry-modpack-finalize-btn"));

    await waitFor(() => {
      expect(mergeServerCommitsMock).toHaveBeenCalledTimes(2);
      expect(screen.queryByTestId("modpack-finalize-error")).not.toBeInTheDocument();
    });
    expect(await screen.findByText("Server & Modpack Ready")).toBeInTheDocument();
  });

});

describe("CreateServerPage sequential naming, stepper, and optional add-ons step", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    listSoftwareMock.mockResolvedValue([
      { type: "vanilla", name: "Vanilla", description: "Official" },
      { type: "paper", name: "Paper", description: "High performance" },
      { type: "fabric", name: "Fabric", description: "Lightweight mod loader" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.21.1"]);
    getAvailablePortMock.mockResolvedValue({ port: 25565 });
    healthMock.mockResolvedValue({ docker: true });
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: false });
    mutateAsyncMock.mockResolvedValue({ server_id: "srv-addons-1" });
    searchMarketplaceGlobalMock.mockResolvedValue({
      items: [
        {
          project_id: "pl-essentials",
          slug: "essentialsx",
          title: "EssentialsX",
          description: "Essential commands and utilities",
          author: "EssentialsTeam",
          project_types: ["plugin"],
          downloads: 500000,
          follows: 1200,
          icon_url: null,
          latest_version_id: "v1",
          categories: ["utility"],
          loaders: ["paper"],
          client_side: null,
          server_side: null,
          date_modified: "2026-01-01T00:00:00Z",
          color: null,
        },
      ],
      total_hits: 1,
      offset: 0,
      limit: 12,
    });
  });

  it("auto-generates 'Server 2' when 'Server' already exists", async () => {
    listServersMock.mockResolvedValue([{ name: "Server" }]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Vanilla/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    const nameInput = (await screen.findByLabelText("Server Name")) as HTMLInputElement;
    expect(nameInput.value).toBe("Server 2");
  });

  it("auto-generates 'Server 3' when 'Server' and 'Server 2' already exist", async () => {
    listServersMock.mockResolvedValue([{ name: "Server" }, { name: "Server 2" }]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    const nameInput = (await screen.findByLabelText("Server Name")) as HTMLInputElement;
    expect(nameInput.value).toBe("Server 3");
  });

  it("shows connected stepper with Plugins for Paper, Mods & Modpack for Fabric, and neither for Vanilla", async () => {
    const user = userEvent.setup();
    renderPage();

    const stepNav = screen.getByRole("navigation", { name: "Server creation steps" });
    expect(stepNav).not.toHaveTextContent("Plugins");
    expect(stepNav).not.toHaveTextContent("Mods & Modpack");

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    expect(screen.getByRole("navigation", { name: "Server creation steps" })).toHaveTextContent(
      "Plugins",
    );

    await user.click(await screen.findByRole("button", { name: "Back" }));
    await user.click(await screen.findByRole("button", { name: /Fabric/i }));
    expect(screen.getByRole("navigation", { name: "Server creation steps" })).toHaveTextContent(
      "Mods",
    );
  });

  it("lets users browse and multi-select plugins on Paper and installs them after server creation", async () => {
    listServersMock.mockResolvedValue([]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));

    expect(await screen.findByText("Browse Plugins (Optional)")).toBeInTheDocument();
    expect(searchMarketplaceGlobalMock).toHaveBeenCalledWith(
      "",
      "plugin",
      12,
      0,
      "paper",
      undefined,
      "1.21.1",
    );
    const card = await screen.findByTestId("addon-card-pl-essentials");
    await user.click(card);
    expect(screen.getByTestId("wizard-selected-addons")).toHaveTextContent("EssentialsX");

    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Review & Create")).toBeInTheDocument();
    expect(screen.getByText("Selected Plugins")).toBeInTheDocument();
    expect(screen.getByText("1 (EssentialsX)")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Create Server" }));

    await waitFor(() => {
      expect(installFromMarketplaceMock).toHaveBeenCalledWith("srv-addons-1", {
        project_id: "pl-essentials",
        minecraft_version: "1.21.1",
      });
    });
    expect(await screen.findByText("Server Created")).toBeInTheDocument();
  });

  it("installs addons onto a staging branch and auto-merges into main when mode is advanced", async () => {
    listServersMock.mockResolvedValue([]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));

    const advCard = await screen.findByTestId("server-mode-advanced");
    await user.click(advCard);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));

    expect(await screen.findByText("Browse Plugins (Optional)")).toBeInTheDocument();
    await user.click(await screen.findByTestId("addon-card-pl-essentials"));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    await waitFor(() => {
      expect(createServerBranchMock).toHaveBeenCalledWith("srv-addons-1", {
        name: "setup-initial-addons",
      });
      expect(installFromMarketplaceMock).toHaveBeenCalledWith(
        "srv-addons-1",
        {
          project_id: "pl-essentials",
          minecraft_version: "1.21.1",
        },
        "setup-initial-addons",
      );
      expect(createServerCommitMock).toHaveBeenCalledWith(
        "srv-addons-1",
        expect.objectContaining({ branch_name: "setup-initial-addons" }),
      );
      expect(mergeServerCommitsMock).toHaveBeenCalledWith(
        "srv-addons-1",
        expect.objectContaining({
          target_branch_name: "main",
          source_branch_name: "setup-initial-addons",
          force: true,
          force_bypass_protection: true,
        }),
      );
      expect(deleteServerBranchMock).toHaveBeenCalledWith(
        "srv-addons-1",
        "setup-initial-addons",
      );
    });
    expect(await screen.findByText("Server Created")).toBeInTheDocument();
    expect(screen.queryByText(/Some optional add-ons could not be installed/i)).not.toBeInTheDocument();
  });

  async function driveAdvancedPurpurWithEssentials(
    user: ReturnType<typeof userEvent.setup>,
  ) {
    await user.click(await screen.findByRole("button", { name: /Purpur/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    await user.click(await screen.findByTestId("server-mode-advanced"));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Browse Plugins (Optional)")).toBeInTheDocument();
    await user.click(await screen.findByTestId("addon-card-pl-essentials"));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Create Server" }));
  }

  it("advanced Purpur creation saves, merges, live-syncs and deletes the initial plugins branch in order", async () => {
    listServersMock.mockResolvedValue([]);
    listSoftwareMock.mockResolvedValue([
      { type: "purpur", name: "Purpur", description: "Feature-rich fork" },
    ]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    const qc = new QueryClient();
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const user = userEvent.setup();
    renderPage(qc);

    await driveAdvancedPurpurWithEssentials(user);

    await waitFor(() => {
      expect(deleteServerBranchMock).toHaveBeenCalledWith(
        "srv-addons-1",
        "setup-initial-addons",
      );
    });
    const order = [
      createServerBranchMock,
      installFromMarketplaceMock,
      createServerCommitMock,
      mergeServerCommitsMock,
      deleteServerBranchMock,
    ].map((m) => m.mock.invocationCallOrder[0]);
    expect(order.every((n) => typeof n === "number")).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(createServerCommitMock).toHaveBeenCalledWith(
      "srv-addons-1",
      expect.objectContaining({
        branch_name: "setup-initial-addons",
        message: expect.stringMatching(/install initial add-ons/i),
      }),
    );
    expect(mergeServerCommitsMock).toHaveBeenCalledWith(
      "srv-addons-1",
      expect.objectContaining({
        target_branch_name: "main",
        source_branch_name: "setup-initial-addons",
        force: true,
        force_bypass_protection: true,
      }),
    );
    expect(invalidateSpy).toHaveBeenCalled();
    expect(await screen.findByText("Server Created")).toBeInTheDocument();
    expect(screen.queryByTestId("addons-finalize-error")).not.toBeInTheDocument();
    expect(screen.queryByText(/Some optional add-ons could not be installed/i)).not.toBeInTheDocument();
  });

  it("shows a recoverable Retry finalize when saving initial plugins to main fails", async () => {
    listServersMock.mockResolvedValue([]);
    listSoftwareMock.mockResolvedValue([
      { type: "purpur", name: "Purpur", description: "Feature-rich fork" },
    ]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    mergeServerCommitsMock.mockRejectedValueOnce(new Error("merge exploded"));
    const user = userEvent.setup();
    renderPage();

    await driveAdvancedPurpurWithEssentials(user);

    expect(await screen.findByTestId("addons-finalize-error")).toHaveTextContent(
      /merge exploded/i,
    );
    expect(deleteServerBranchMock).not.toHaveBeenCalled();

    await user.click(screen.getByTestId("retry-addons-finalize-btn"));

    await waitFor(() => {
      expect(mergeServerCommitsMock).toHaveBeenCalledTimes(2);
      expect(deleteServerBranchMock).toHaveBeenCalledWith(
        "srv-addons-1",
        "setup-initial-addons",
      );
      expect(screen.queryByTestId("addons-finalize-error")).not.toBeInTheDocument();
    });
    // Retry resumes at the merge stage: the branch is not committed twice.
    expect(createServerCommitMock).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(/ready with 1 installed \(EssentialsX\)/i)).toBeInTheDocument();
  });

  it("surfaces setup-branch delete failures instead of swallowing them and retries only the delete", async () => {
    listServersMock.mockResolvedValue([]);
    listSoftwareMock.mockResolvedValue([
      { type: "purpur", name: "Purpur", description: "Feature-rich fork" },
    ]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    deleteServerBranchMock.mockRejectedValueOnce(new Error("delete exploded"));
    const user = userEvent.setup();
    renderPage();

    await driveAdvancedPurpurWithEssentials(user);

    expect(await screen.findByTestId("addons-finalize-error")).toHaveTextContent(
      /delete exploded/i,
    );

    await user.click(screen.getByTestId("retry-addons-finalize-btn"));

    await waitFor(() => {
      expect(deleteServerBranchMock).toHaveBeenCalledTimes(2);
      expect(screen.queryByTestId("addons-finalize-error")).not.toBeInTheDocument();
    });
    expect(mergeServerCommitsMock).toHaveBeenCalledTimes(1);
    expect(createServerCommitMock).toHaveBeenCalledTimes(1);
  });

  it("blocks console navigation until async add-ons finish merging and deploying live", async () => {
    useProvisionProgressStore.getState().clear();
    listServersMock.mockResolvedValue([]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    mutateAsyncMock.mockResolvedValue({
      server_id: "srv-async-addons",
      provisioning_progress: {
        status: "provisioning",
        percent: 20,
        current_step_id: "download_core",
        message: "Downloading server core...",
        steps: [],
        activity: [],
        artifacts: [],
      },
    });
    let resolveMerge: ((value: unknown) => void) | null = null;
    mergeServerCommitsMock.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveMerge = resolve as (value: unknown) => void;
        }),
    );
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.1" }));
    await user.click(await screen.findByTestId("server-mode-advanced"));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Browse Plugins (Optional)")).toBeInTheDocument();
    await user.click(await screen.findByTestId("addon-card-pl-essentials"));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Create Server" }));

    expect(await screen.findByTestId("creation-progress-checklist")).toBeInTheDocument();
    expect(screen.getByTestId("creation-stage-Creating server")).toHaveAttribute(
      "data-status",
      "active",
    );
    expect(screen.queryByRole("button", { name: /Open Server Console/i })).not.toBeInTheDocument();

    act(() => {
      useProvisionProgressStore.getState().setProgress("srv-async-addons", {
        stage: "success",
        percent: 100,
        message: "Server ready",
        timestamp: Date.now(),
        snapshot: {
          server_id: "srv-async-addons",
          status: "completed",
          percent: 100,
          current_step_id: "finalize",
          message: "Server ready",
          started_at: "2026-12-07T10:00:00Z",
          elapsed_ms: 4200,
          steps: [],
          activity: [],
          artifacts: [],
        },
      });
    });

    await waitFor(() => {
      expect(mergeServerCommitsMock).toHaveBeenCalledWith(
        "srv-async-addons",
        expect.objectContaining({ source_branch_name: "setup-initial-addons" }),
      );
    });
    // Merge still in flight: console stays blocked and branch is not deleted.
    expect(screen.queryByRole("button", { name: /Open Server Console/i })).not.toBeInTheDocument();
    expect(screen.getByTestId("creation-stage-Applying changes to main")).toHaveAttribute(
      "data-status",
      "active",
    );
    expect(deleteServerBranchMock).not.toHaveBeenCalled();

    let finish!: (value: unknown) => void;
    getSetupOperation.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await act(async () => {
      resolveMerge?.({ commit_id: "m1", live_sync: "syncing", operation_id: "apply-1" });
    });
    await waitFor(() => expect(getSetupOperation).toHaveBeenCalledWith("apply-1"));
    expect(deleteServerBranchMock).not.toHaveBeenCalled();
    await act(async () => finish({ status: "COMPLETED" }));

    await waitFor(() => {
      expect(deleteServerBranchMock).toHaveBeenCalledWith(
        "srv-async-addons",
        "setup-initial-addons",
      );
    });
    expect(await screen.findByRole("button", { name: /Open Server Console/i })).toBeInTheDocument();
    expect(screen.getByTestId("creation-stage-Ready")).toHaveAttribute("data-status", "done");
  });

  it("keeps console blocked with Retry finalize when merge reports live_sync pending", async () => {
    listServersMock.mockResolvedValue([]);
    listSoftwareMock.mockResolvedValue([
      { type: "purpur", name: "Purpur", description: "Feature-rich fork" },
    ]);
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    mergeServerCommitsMock.mockResolvedValueOnce({
      commit_id: "m1",
      live_sync: "pending",
      live_sync_reason: "Server is running; stop it before applying merged changes.",
    });
    const user = userEvent.setup();
    renderPage();

    await driveAdvancedPurpurWithEssentials(user);

    expect(await screen.findByTestId("addons-finalize-error")).toHaveTextContent(
      /not live yet/i,
    );
    expect(deleteServerBranchMock).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: /Open Server Console/i })).not.toBeInTheDocument();
    expect(screen.getByTestId("creation-stage-Applying changes to main")).toHaveAttribute(
      "data-status",
      "failed",
    );

    await user.click(screen.getByTestId("retry-addons-finalize-btn"));

    await waitFor(() => {
      expect(mergeServerCommitsMock).toHaveBeenCalledTimes(2);
      expect(deleteServerBranchMock).toHaveBeenCalledWith(
        "srv-addons-1",
        "setup-initial-addons",
      );
      expect(screen.queryByTestId("addons-finalize-error")).not.toBeInTheDocument();
    });
    expect(await screen.findByRole("button", { name: /Open Server Console/i })).toBeInTheDocument();
  });

  it("defaults VersionStep to Main Versions and separates 26.x / snapshots into their own tab", async () => {
    listSoftwareVersionsMock.mockResolvedValue([
      "26.1-snapshot-1",
      "26.0",
      "1.21.4",
      "1.21.3",
      "1.21.2",
      "1.21.1",
      "1.20.4",
    ]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    expect(await screen.findByRole("button", { name: "1.21.4" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1.21.1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "1.20.4" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "1.21.2" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "26.0" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "26.1-snapshot-1" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /Snapshots & 26\.x \(2\)/i }));
    expect(screen.getByRole("button", { name: "26.0" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "26.1-snapshot-1" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "1.21.4" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /All Versions \(7\)/i }));
    expect(screen.getByRole("button", { name: "1.21.2" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "26.0" })).toBeInTheDocument();
  });

  it("preserves spawn_protection = 0 instead of coercing to 16 and blocks Next when minRam > maxRam", async () => {
    listSoftwareVersionsMock.mockResolvedValue(["1.21.4"]);
    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Paper/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.4" }));

    // Set minRam > maxRam -> Next should be disabled with inline validation
    const [minRamInput] = screen.getAllByRole("spinbutton").slice(2, 4);
    await user.clear(minRamInput);
    await user.type(minRamInput, "4096");
    expect(screen.getByText(/Minimum RAM \(4096 MB\) cannot exceed Maximum RAM/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();

    // Restore valid RAM via preset and proceed to properties
    await user.click(screen.getByRole("button", { name: "2 GB" }));
    await user.click(screen.getByRole("button", { name: "Next" }));

    await user.click(await screen.findByRole("button", { name: /Advanced Server Properties/i }));
    const spawnInput = await screen.findByLabelText("Spawn Protection Radius");
    await user.clear(spawnInput);
    await user.type(spawnInput, "0");

    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: /Skip/ }));
    await user.click(await screen.findByRole("button", { name: "Create Server" }));

    await waitFor(() => {
      expect(mutateAsyncMock).toHaveBeenCalledWith(
        expect.objectContaining({
          spawn_protection: 0,
        }),
      );
    });
  });

  it("displays Review & Confirm summary with Java runtime, resources, properties, and what-will-happen note without section Edit buttons", async () => {
    listServersMock.mockResolvedValue([]);
    listSoftwareMock.mockResolvedValue([
      { type: "purpur", name: "Purpur", description: "Feature-rich fork" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.21.11"]);
    getAvailablePortMock.mockResolvedValue({ port: 25577 });

    const user = userEvent.setup();
    renderPage();

    await user.click(await screen.findByRole("button", { name: /Purpur/i }));
    await user.click(await screen.findByRole("button", { name: "1.21.11" }));

    const nameInput = await screen.findByLabelText("Server Name");
    await user.clear(nameInput);
    await user.type(nameInput, "Purpur Review Server");
    await user.click(screen.getByRole("button", { name: "4 GB" }));

    // Next -> Properties -> Next -> Plugins -> Skip -> Review
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: /Skip/i }));

    const card = await screen.findByTestId("review-confirm-card");
    expect(card).toHaveTextContent("Purpur Review Server");
    expect(card).toHaveTextContent("Purpur");
    expect(card).toHaveTextContent("1.21.11");
    expect(card).toHaveTextContent("Java 21");
    expect(card).toHaveTextContent("2048 - 4096 MB");
    expect(card).toHaveTextContent("25577");
    expect(card).toHaveTextContent("survival");
    expect(card).toHaveTextContent("easy");
    expect(card).toHaveTextContent("10 chunks");
    expect(card).toHaveTextContent("16 blocks");

    const note = screen.getByTestId("review-what-happens-note");
    expect(note).toHaveTextContent(/Downloads Purpur 1\.21\.11 and verifies the file/i);

    expect(screen.queryAllByRole("button", { name: /^Edit$/i })).toHaveLength(0);
  });

  it("auto-opens ModpackInstallWizardModal after async Forge provisioning finishes and never double-opens", async () => {
    getSetupStatusMock.mockResolvedValue({ advanced_mode_enabled: true });
    useProvisionProgressStore.getState().clear();
    listSoftwareMock.mockResolvedValue([
      { type: "forge", name: "Forge", description: "Classic mod loader" },
    ]);
    listSoftwareVersionsMock.mockResolvedValue(["1.20.1"]);
    searchMarketplaceGlobalMock.mockResolvedValue({
      items: [
        {
          project_id: "pack-zombie",
          slug: "zombie-invade",
          title: "Zombie Invade 100 Days",
          description: "Hardcore zombie survival modpack",
          author: "tester",
          project_types: ["modpack"],
          downloads: 50000,
          follows: 1200,
          icon_url: "",
          latest_version_id: "ver-zombie-1",
          categories: ["forge"],
          loaders: ["forge"],
        },
      ],
      total_hits: 1,
      offset: 0,
      limit: 12,
    });
    getMarketplaceProjectVersionsMock.mockResolvedValue({
      project_id: "pack-zombie",
      versions: [
        {
          version_id: "ver-zombie-1",
          project_id: "pack-zombie",
          version_number: "1.0.0",
          name: "Zombie Invade 1.0.0",
          game_versions: ["1.20.1"],
          loaders: ["forge"],
          files: [
            {
              url: "https://cdn.modrinth.com/zombie-1.0.0.mrpack",
              filename: "zombie-1.0.0.mrpack",
              size_bytes: 204800,
              sha1: "a",
              sha512: "b",
              primary: true,
            },
          ],
          dependencies: [],
          version_type: "release",
        },
      ],
      selected: null,
      notice: "",
      notice_kind: "",
      total: 1,
    });
    mutateAsyncMock.mockResolvedValue({
      server_id: "srv-forge-async-1",
      provisioning_progress: {
        status: "provisioning",
        percent: 20,
        current_step_id: "download_core",
        message: "Downloading Forge installer...",
        steps: [],
        activity: [],
        artifacts: [],
      },
    });
    inspectModpackMock.mockResolvedValue({
      server_id: "srv-forge-async-1",
      staged_pack_id: "staged-zombie-1",
      source: "modrinth",
      mc_version: "1.20.1",
      loader_id: "forge",
      loader_version: "47.3.0",
      has_unresolved_blockers: false,
      plan: {
        source: "modrinth",
        mc_version: "1.20.1",
        loader_id: "forge",
        loader_version: "47.3.0",
        version_label: "1.0.0",
        files: [],
        overrides: [],
        manual_blockers: [],
        skipped_client_files: [],
        skipped_client_override_jars: [],
        skipped_optional_files: [],
        warnings: [],
        has_unresolved_blockers: false,
      },
    });

    const user = userEvent.setup();
    renderPage();

    // Switch to Modpack creation mode and select the Forge modpack
    await user.click(await screen.findByTestId("software-card-modpack"));
    await user.click(await screen.findByTestId("modpack-card-pack-zombie"));
    await user.click(await screen.findByTestId("modpack-version-row-ver-zombie-1"));
    await user.click(screen.getByTestId("modpack-step-continue-btn"));

    // Proceed through Config -> Properties -> Review -> Create Server
    expect(await screen.findByText("Server Configuration")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Next$/i }));
    await user.click(await screen.findByRole("button", { name: /^Next$/i }));
    await user.click(await screen.findByRole("button", { name: "Create Server" }));

    // While provisioning is still running: waiting banner is visible, modal is NOT open,
    // and Open Server Console is NOT shown as a primary CTA.
    expect(
      await screen.findByTestId("modpack-waiting-provisioning-banner"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Open Server Console/i })).not.toBeInTheDocument();
    expect(inspectModpackMock).not.toHaveBeenCalled();

    // Live provisioning transitions to "completed" via store update
    act(() => {
      useProvisionProgressStore.getState().setProgress("srv-forge-async-1", {
        stage: "success",
        percent: 100,
        message: "Server ready",
        timestamp: Date.now(),
        snapshot: {
          server_id: "srv-forge-async-1",
          status: "completed",
          percent: 100,
          current_step_id: "finalize",
          message: "Server ready",
          started_at: "2026-12-07T10:00:00Z",
          elapsed_ms: 4200,
          steps: [],
          activity: [],
          artifacts: [],
        },
      });
    });

    // ModpackInstallWizardModal auto-opens and inspects the selected Modrinth version
    await waitFor(() => {
      expect(inspectModpackMock).toHaveBeenCalledWith(
        "srv-forge-async-1",
        { modrinthVersionId: "ver-zombie-1", modrinthProjectId: "pack-zombie" },
        expect.any(Object),
      );
    });
    expect(await screen.findByRole("dialog")).toBeInTheDocument();

    // Closing the modal must NOT auto-open it a second time, and done screen keeps
    // "Install Selected Modpack" as primary CTA + secondary skip link.
    const closeBtn = screen.getByRole("button", { name: /close/i });
    await user.click(closeBtn);
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(screen.getByTestId("open-modpack-installer-btn")).toHaveTextContent(
      /Install Selected Modpack/i,
    );
    expect(screen.getByTestId("skip-modpack-open-console-btn")).toBeInTheDocument();
    expect(inspectModpackMock).toHaveBeenCalledTimes(1);
  });

});

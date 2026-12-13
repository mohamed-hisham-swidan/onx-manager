import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { CommitDiffModal } from "./CommitDiffModal";

const mockDiffCommits = vi.fn();

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    diffCommits: (...args: unknown[]) => mockDiffCommits(...args),
  }),
}));

describe("CommitDiffModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders real config file paths when configs are arrays (not numeric indices 0, 1)", async () => {
    mockDiffCommits.mockResolvedValue({
      from_commit_id: "aaaaaaa1111111",
      to_commit_id: "bbbbbbb2222222",
      has_changes: true,
      server_type: null,
      minecraft_version: null,
      configs: {
        added: ["config/new-plugin.yml"],
        modified: ["server.properties", "paper-global.yml"],
        removed: ["old-config.yml"],
      },
      mods: { added: [], removed: [], modified: [] },
      env_vars: {},
    });

    render(
      <CommitDiffModal
        isOpen={true}
        onClose={vi.fn()}
        serverId="srv-1"
        fromCommitId="aaaaaaa1111111"
        toCommitId="bbbbbbb2222222"
      />,
    );

    const configsTab = await screen.findByRole("button", { name: /Config Files \(4\)/i });
    fireEvent.click(configsTab);

    await waitFor(() => {
      expect(screen.getByText("+ config/new-plugin.yml")).toBeInTheDocument();
      expect(screen.getByText("~ server.properties")).toBeInTheDocument();
      expect(screen.getByText("~ paper-global.yml")).toBeInTheDocument();
      expect(screen.getByText("- old-config.yml")).toBeInTheDocument();
    });

    expect(screen.queryByText("+ 0")).not.toBeInTheDocument();
    expect(screen.queryByText("~ 0")).not.toBeInTheDocument();
  });

  it("accepts serverType/minecraftVersion props: file-first summary shows 'Runtime unchanged · Purpur 1.21.11' and 'Plugins (0)'", async () => {
    mockDiffCommits.mockResolvedValue({
      from_commit_id: "aaaaaaa1111111",
      to_commit_id: "bbbbbbb2222222",
      has_changes: true,
      server_type: null,
      minecraft_version: null,
      version_changed: false,
      configs: {
        added: ["config/new-plugin.yml"],
        modified: ["server.properties"],
        removed: [],
        property_changes: ["-view-distance=8", "+view-distance=12"],
      },
      mods: { added: [], removed: [], modified: [] },
      env_vars: { added: {}, modified: {}, removed: {} },
    });

    render(
      <CommitDiffModal
        isOpen={true}
        onClose={vi.fn()}
        serverId="srv-1"
        serverType="purpur"
        minecraftVersion="1.21.11"
        fromCommitId="aaaaaaa1111111"
        toCommitId="bbbbbbb2222222"
      />,
    );

    // File-first summary: config files are listed on the default Summary tab
    // without needing to open the Config Files tab first.
    await waitFor(() => {
      expect(screen.getByText("+ config/new-plugin.yml")).toBeInTheDocument();
      expect(screen.getByText("~ server.properties")).toBeInTheDocument();
    });
    expect(screen.getByText(/Runtime unchanged · Purpur 1\.21\.11/)).toBeInTheDocument();
    expect(screen.getByText("-view-distance=8")).toBeInTheDocument();
    expect(screen.getByText("+view-distance=12")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Plugins \(0\)/i })).toBeInTheDocument();
    expect(mockDiffCommits).toHaveBeenCalledWith(
      "srv-1",
      "aaaaaaa1111111",
      "bbbbbbb2222222",
    );
  });
});

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import {
  CreateBranchModal,
  CreateCommitModal,
  DeployLiveModal,
  MergeBranchModal,
} from "./VersioningModals";
import { CommitTimeline } from "./CommitTimeline";
import type { ServerBranch, ServerCommit } from "@/server_manager/types";

const mockMergeServerCommits = vi.fn();
const mockDiffCommits = vi.fn();
const mockGetLiveChanges = vi.fn();
const mockPreviewVersioningRefresh = vi.fn((serverId: string, target?: string) =>
  Promise.resolve({
    server_id: serverId,
    operation: "deploy",
    preview_id: "0".repeat(64),
    saved_sha: target ?? "abcdef1234567890",
    deployed_sha: "abcdef1234567890",
    entries: [],
  }),
);

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({
    mergeServerCommits: mockMergeServerCommits,
    diffCommits: mockDiffCommits,
    getLiveChanges: mockGetLiveChanges,
    previewVersioningRefresh: mockPreviewVersioningRefresh,
  }),
}));

const mockCommit: ServerCommit = {
  id: "abcdef1234567890",
  server_id: "srv-1",
  branch_id: "main",
  parent_commit_id: null,
  author_id: null,
  message: "Test commit",
  created_at: new Date().toISOString(),
  world_snapshot_id: null,
  manifest: {
    server_type: "paper",
    minecraft_version: "1.21",
    configs: { "server.properties": "motd=Test" },
    mods: [],
    env_vars: {},
    java_args: "",
  },
};

describe("VersioningModals accessibility and migration contracts", () => {
  beforeEach(() => {
    document.body.style.overflow = "";
    vi.clearAllMocks();
    mockDiffCommits.mockResolvedValue({
      from_commit_id: "main",
      to_commit_id: "add_plugin",
      has_changes: true,
      configs: { added: {}, modified: {}, removed: {} },
      env_vars: {},
      mods: { added: [], modified: [], removed: [] },
    });
    mockGetLiveChanges.mockResolvedValue({ changes: [], auto_commit: null });
  });

  describe("CreateBranchModal", () => {
    it("renders role='dialog' with accessible name, locks scroll, and responds to Escape", () => {
      const onClose = vi.fn();
      const { unmount } = render(
        <CreateBranchModal
          isOpen={true}
          branchName=""
          onBranchNameChange={vi.fn()}
          onSubmit={vi.fn()}
          onClose={onClose}
        />
      );

      const dialog = screen.getByRole("dialog", { name: "Create New Branch" });
      expect(dialog).toBeInTheDocument();
      expect(document.body.style.overflow).toBe("hidden");

      // Escape key closes modal (new accessible behavior)
      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).toHaveBeenCalled();

      // Backdrop click should not close (preserving closeOnBackdrop=false)
      const backdrop = document.querySelector(".fixed.inset-0.bg-surface-overlay");
      expect(backdrop).toBeInTheDocument();
      fireEvent.click(backdrop!);
      expect(onClose).toHaveBeenCalledTimes(1);

      unmount();
      expect(document.body.style.overflow).toBe("");
    });

    it("ignores Escape and disables cancel button while pending", () => {
      const onClose = vi.fn();
      render(
        <CreateBranchModal
          isOpen={true}
          branchName="test"
          onBranchNameChange={vi.fn()}
          onSubmit={vi.fn()}
          onClose={onClose}
          isPending={true}
        />
      );

      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      expect(cancelBtn).toBeDisabled();

      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
    });
  });

  describe("CreateCommitModal", () => {
    it("renders role='dialog' with accessible name, locks scroll, and responds to Escape", () => {
      const onClose = vi.fn();
      const { unmount } = render(
        <CreateCommitModal
          isOpen={true}
          message=""
          onMessageChange={vi.fn()}
          forceBypass={false}
          onForceBypassChange={vi.fn()}
          forceReason=""
          onForceReasonChange={vi.fn()}
          selectedBranch="main"
          currentBranchObj={null}
          isDirectCommitBlocked={false}
          allowForceBypass={false}
          onSubmit={vi.fn()}
          onClose={onClose}
        />
      );

      const dialog = screen.getByRole("dialog", { name: "Create Snapshot Commit" });
      expect(dialog).toBeInTheDocument();
      expect(document.body.style.overflow).toBe("hidden");

      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).toHaveBeenCalled();

      unmount();
      expect(document.body.style.overflow).toBe("");
    });

    it("ignores Escape and disables cancel button while pending", () => {
      const onClose = vi.fn();
      render(
        <CreateCommitModal
          isOpen={true}
          message="test message"
          onMessageChange={vi.fn()}
          forceBypass={false}
          onForceBypassChange={vi.fn()}
          forceReason=""
          onForceReasonChange={vi.fn()}
          selectedBranch="main"
          currentBranchObj={null}
          isDirectCommitBlocked={false}
          allowForceBypass={false}
          onSubmit={vi.fn()}
          onClose={onClose}
          isPending={true}
        />
      );

      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      expect(cancelBtn).toBeDisabled();

      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
    });
  });

  describe("DeployLiveModal test-boot", () => {
    it("defaults unchecked for restore, resets on reopen/target change, and forwards the toggle", async () => {
      const user = userEvent.setup();
      const onConfirm = vi.fn().mockResolvedValue(undefined);
      const onClose = vi.fn();
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const { rerender } = render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={mockCommit}
            onConfirm={onConfirm}
            onClose={onClose}
          />
        </QueryClientProvider>
      );

      const dialog = screen.getByRole("dialog", {
        name: "Restore Snapshot to Live Server",
      });
      const checkbox = within(dialog).getByLabelText(
        /Test-boot after applying/i
      );
      expect(checkbox).toBeVisible();
      expect(checkbox).not.toBeChecked();

      await user.click(checkbox);
      expect(checkbox).toBeChecked();

      // Closing and reopening resets the opt-in checkbox.
      rerender(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen={false}
            targetCommit={mockCommit}
            onConfirm={onConfirm}
            onClose={onClose}
          />
        </QueryClientProvider>
      );
      rerender(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={mockCommit}
            onConfirm={onConfirm}
            onClose={onClose}
          />
        </QueryClientProvider>
      );
      const reopened = screen.getByRole("dialog", {
        name: "Restore Snapshot to Live Server",
      });
      expect(
        within(reopened).getByLabelText(/Test-boot after applying/i)
      ).not.toBeChecked();

      // Switching the restore target while open also resets it.
      const otherCommit = { ...mockCommit, id: "fedcba9876543210" };
      rerender(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={otherCommit}
            onConfirm={onConfirm}
            onClose={onClose}
          />
        </QueryClientProvider>
      );
      expect(
        within(reopened).getByLabelText(/Test-boot after applying/i)
      ).not.toBeChecked();

      const restoreBtn = within(reopened).getByRole("button", { name: "Restore to Live" });
      await waitFor(() => expect(restoreBtn).not.toBeDisabled());
      await user.click(restoreBtn);
      expect(onConfirm).toHaveBeenCalledWith(
        { preview_id: "0".repeat(64), choices: {} },
        otherCommit.id,
        false
      );
    });

    it("forwards runHealthGate=true when the operator opts in", async () => {
      const user = userEvent.setup();
      const onConfirm = vi.fn().mockResolvedValue(undefined);
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={mockCommit}
            onConfirm={onConfirm}
            onClose={vi.fn()}
          />
        </QueryClientProvider>
      );

      const dialog = screen.getByRole("dialog", {
        name: "Restore Snapshot to Live Server",
      });
      await user.click(
        within(dialog).getByLabelText(/Test-boot after applying/i)
      );
      const restoreBtn = within(dialog).getByRole("button", { name: "Restore to Live" });
      await waitFor(() => expect(restoreBtn).not.toBeDisabled());
      await user.click(restoreBtn);

      expect(onConfirm).toHaveBeenCalledWith(
        { preview_id: "0".repeat(64), choices: {} },
        mockCommit.id,
        true
      );
    });
  });

  describe("MergeBranchModal dirty worktree recovery", () => {
    const branches: ServerBranch[] = [
      {
        id: "b-main",
        server_id: "srv-1",
        name: "main",
        head_commit_id: "aaaa1111",
        created_at: "2026-12-01T00:00:00Z",
        status: "active",
        is_protected: true,
      },
      {
        id: "b-feat",
        server_id: "srv-1",
        name: "add_plugin",
        head_commit_id: "bbbb2222",
        created_at: "2026-12-02T00:00:00Z",
        status: "active",
        is_protected: false,
      },
    ];

    it("surfaces DIRTY_WORKTREE dirty_paths and supports Save Changes & Merge and Discard Changes & Merge", async () => {
      const user = userEvent.setup();
      const dirtyErr = Object.assign(
        new Error("Branch 'add_plugin' has uncommitted changes in its worktree"),
        {
          status: 409,
          code: "DIRTY_WORKTREE",
          detail: {
            branch: "add_plugin",
            dirty_paths: ["onx-jars.lock.json", "config/app.yml"],
          },
        },
      );
      mockMergeServerCommits
        .mockRejectedValueOnce(dirtyErr)
        .mockResolvedValueOnce({ commit_id: "cccc3333", warnings: [] });

      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onClose={vi.fn()}
        />,
      );

      await user.click(screen.getByRole("button", { name: "Merge Branch" }));

      const dirtyPanel = await screen.findByTestId("merge-dirty-worktree-panel");
      expect(dirtyPanel).toHaveTextContent("add_plugin");
      expect(dirtyPanel).toHaveTextContent("onx-jars.lock.json");
      expect(dirtyPanel).toHaveTextContent("Pending plugin/mod changes");
      expect(dirtyPanel).toHaveTextContent("config/app.yml");

      // Test Discard inline confirmation flow
      await user.click(screen.getByTestId("merge-discard-and-continue-btn"));
      expect(screen.getByTestId("merge-discard-confirm-box")).toHaveTextContent(
        "permanently discards",
      );

      // Click Save Changes & Merge to retry with on_dirty='commit'
      await user.click(screen.getByTestId("merge-save-and-continue-btn"));

      await waitFor(() => {
        expect(mockMergeServerCommits).toHaveBeenNthCalledWith(
          2,
          "srv-1",
          expect.objectContaining({
            target_branch_name: "main",
            source_branch_name: "add_plugin",
            on_dirty: "commit",
          }),
        );
      });
    });

    it("hides auto-discard buttons when main itself is dirty", async () => {
      const user = userEvent.setup();
      const mainDirtyErr = Object.assign(
        new Error("Branch 'main' has uncommitted changes in its worktree"),
        {
          status: 409,
          code: "DIRTY_WORKTREE",
          detail: {
            branch: "main",
            dirty_paths: ["server.properties"],
          },
        },
      );
      mockMergeServerCommits.mockRejectedValueOnce(mainDirtyErr);

      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onClose={vi.fn()}
        />,
      );

      await user.click(screen.getByRole("button", { name: "Merge Branch" }));

      const dirtyPanel = await screen.findByTestId("merge-dirty-worktree-panel");
      expect(dirtyPanel).toHaveTextContent("server.properties");
      expect(dirtyPanel).toHaveTextContent("Automatic discard is disabled for main");
      expect(screen.queryByTestId("merge-save-and-continue-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("merge-discard-and-continue-btn")).not.toBeInTheDocument();
    });
  });

  describe("MergeBranchModal live sync states", () => {
    const branches: ServerBranch[] = [
      {
        id: "b-main",
        server_id: "srv-1",
        name: "main",
        head_commit_id: "aaaa1111",
        created_at: "2026-12-01T00:00:00Z",
        status: "active",
        is_protected: true,
      },
      {
        id: "b-feat",
        server_id: "srv-1",
        name: "add_plugin",
        head_commit_id: "bbbb2222",
        created_at: "2026-12-02T00:00:00Z",
        status: "active",
        is_protected: false,
      },
    ];

    it("shows an optional test-boot action before merging into main", async () => {
      const user = userEvent.setup();
      const onTestBootBranch = vi.fn();
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onTestBootBranch={onTestBootBranch}
          onClose={vi.fn()}
        />,
      );
      expect(screen.getByTestId("merge-test-boot-row")).toHaveTextContent(
        "check this branch boots cleanly",
      );
      await user.click(
        screen.getByRole("button", { name: "Test-boot this branch first" }),
      );
      expect(onTestBootBranch).toHaveBeenCalledWith("add_plugin");
    });

    it("reports applied live sync without a deploy prompt when the server was stopped", async () => {
      const user = userEvent.setup();
      mockMergeServerCommits.mockResolvedValueOnce({
        commit_id: "cccc3333",
        warnings: [],
        live_sync: "applied",
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          serverRunning={false}
          onDeployMain={vi.fn()}
          onClose={vi.fn()}
        />,
      );
      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(
        await screen.findByText(/These changes are now live on your server/),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Deploy main to Live Now" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Apply & Restart Now" }),
      ).not.toBeInTheDocument();
    });

    it("offers Apply & Restart Now or Apply Later when the server is running", async () => {
      const user = userEvent.setup();
      const onApplyAndRestart = vi.fn();
      const onClose = vi.fn();
      mockMergeServerCommits.mockResolvedValueOnce({
        commit_id: "cccc3333",
        warnings: [],
        live_sync: "pending",
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          serverRunning={true}
          onApplyAndRestart={onApplyAndRestart}
          onDeployMain={vi.fn()}
          onClose={onClose}
        />,
      );
      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(
        await screen.findByText(
          /Changes merged to main\. Restart the server now to apply them, or apply later\?/,
        ),
      ).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Apply & Restart Now" }));
      expect(onApplyAndRestart).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalled();
    });
  });

  describe("CommitTimeline & CreateBranchModal commit-pinned branching", () => {
    it("renders Create Branch Here (and never Test in Sandbox) and shows source commit context in CreateBranchModal", async () => {
      const user = userEvent.setup();
      const onCreateBranchFromCommit = vi.fn();
      const commit: ServerCommit = {
        id: "70ff06ac1234567890abcdef1234567890abcdef",
        server_id: "srv-1",
        branch_id: "b-main",
        parent_commit_id: null,
        author_id: "admin",
        message: "Prepare upgrade to 1.21.4",
        manifest: {
          configs: {},
          mods: [],
          env_vars: {},
          java_args: "",
          minecraft_version: "1.21.4",
          server_type: "purpur",
        },
        world_snapshot_id: null,
        created_at: "2026-12-04T10:00:00Z",
      };

      render(
        <CommitTimeline
          serverId="srv-1"
          commits={[commit]}
          tags={[]}
          selectedBranch="main"
          isLoading={false}
          onTagCommit={vi.fn()}
          onCreateBranchFromCommit={onCreateBranchFromCommit}
        />,
      );

      expect(
        screen.queryByRole("button", { name: "Test in Sandbox" }),
      ).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: commit.message }));
      const createBtn = screen.getByRole("button", { name: "Create Branch Here" });
      expect(createBtn).toHaveAttribute(
        "title",
        "Create a new branch starting from this commit",
      );
      await user.click(createBtn);
      expect(onCreateBranchFromCommit).toHaveBeenCalledWith(commit);

      render(
        <CreateBranchModal
          isOpen={true}
          branchName="hotfix-1.21.4"
          onBranchNameChange={vi.fn()}
          onSubmit={vi.fn()}
          onClose={vi.fn()}
          sourceCommit={{
            sha: commit.id,
            shortSha: "70ff06ac",
            message: commit.message,
          }}
        />,
      );

      const chip = screen.getByTestId("create-branch-source-commit");
      expect(chip).toHaveTextContent(
        "Starting from commit 70ff06ac — Prepare upgrade to 1.21.4",
      );
    });
  });
});

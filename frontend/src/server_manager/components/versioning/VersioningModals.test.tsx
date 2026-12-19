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
const mockDeleteServerBranch = vi.fn();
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
    scanLiveChanges: mockGetLiveChanges,
    deleteServerBranch: mockDeleteServerBranch,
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
      configs: { added: {}, modified: { "config/app.yml": { old: "a: 1", new: "a: 2" } }, removed: {} },
      env_vars: {},
      mods: { added: [], modified: [], removed: [] },
    });
    mockDeleteServerBranch.mockResolvedValue({ deleted: true });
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
    function editor(client: QueryClient, branch: string, onSubmit = vi.fn(), open = true) {
      return <QueryClientProvider client={client}>
        <CreateCommitModal serverId="srv-1" selectedBranch={branch} isOpen={open}
          currentBranchObj={null} isDirectCommitBlocked={false} allowForceBypass={false}
          forceBypass={false} forceReason="" onForceBypassChange={vi.fn()} onForceReasonChange={vi.fn()}
          onClose={vi.fn()} onSubmit={onSubmit} />
      </QueryClientProvider>;
    }

    it("keeps edits across refetches, resets to the latest suggestion and scopes drafts to the open branch", async () => {
      const client = new QueryClient();
      const user = userEvent.setup();
      const submit = vi.fn();
      const changes = [{ path: "plugins.lock", change: "modified" }];
      mockGetLiveChanges.mockResolvedValue({ changes, suggested_message: "Add WorldEdit" });
      const { rerender } = render(editor(client, "test", submit));
      const input = await screen.findByDisplayValue("Add WorldEdit");
      expect(screen.getByText("plugins.lock")).toBeInTheDocument();
      await user.clear(input);
      await user.type(input, "My edit");
      mockGetLiveChanges.mockResolvedValue({ changes, suggested_message: "Update plugins" });
      await client.refetchQueries();
      expect(input).toHaveValue("My edit");
      await user.click(screen.getByRole("button", { name: "Reset" }));
      expect(input).toHaveValue("Update plugins");
      await user.click(screen.getByRole("button", { name: "Commit changes" }));
      expect(submit).toHaveBeenCalledWith("Update plugins");
      await user.type(input, " draft");
      rerender(editor(client, "other"));
      await user.type(await screen.findByDisplayValue("Update plugins"), " canceled");
      rerender(editor(client, "other", submit, false));
      rerender(editor(client, "other"));
      expect(await screen.findByDisplayValue("Update plugins")).toBeInTheDocument();
    });

    it("keeps text entered before the scan resolves and blocks a clean commit", async () => {
      let resolveScan!: (scan: unknown) => void;
      mockGetLiveChanges.mockReturnValueOnce(new Promise(resolve => { resolveScan = resolve; }));
      render(editor(new QueryClient(), "main"));
      const input = screen.getByPlaceholderText("Describe your changes...");
      fireEvent.change(input, { target: { value: "My draft" } });
      resolveScan({ changes: [], suggested_message: "Automatic" });
      expect(await screen.findByText("No uncommitted changes on this branch.")).toBeInTheDocument();
      expect(input).toHaveValue("My draft");
      expect(screen.getByRole("button", { name: "Commit changes" })).toBeDisabled();
    });
    it("renders role='dialog' with accessible name, locks scroll, and responds to Escape", () => {
      const onClose = vi.fn();
      const { unmount } = render(
        <QueryClientProvider client={new QueryClient()}>
        <CreateCommitModal
          isOpen={true}
          serverId="srv-1"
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
        </QueryClientProvider>
      );

      const dialog = screen.getByRole("dialog", { name: "Commit changes" });
      expect(dialog).toBeInTheDocument();
      expect(
        within(dialog).getByRole("button", { name: "Commit changes" }),
      ).toBeInTheDocument();
      expect(
        within(dialog).queryByRole("button", { name: /Commit Snapshot|Create Snapshot/i }),
      ).not.toBeInTheDocument();
      expect(document.body.style.overflow).toBe("hidden");

      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).toHaveBeenCalled();

      unmount();
      expect(document.body.style.overflow).toBe("");
    });

    it("ignores Escape and disables cancel button while pending", () => {
      const onClose = vi.fn();
      render(
        <QueryClientProvider client={new QueryClient()}>
        <CreateCommitModal
          isOpen={true}
          serverId="srv-1"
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
        </QueryClientProvider>
      );

      const cancelBtn = screen.getByRole("button", { name: "Cancel" });
      expect(cancelBtn).toBeDisabled();

      fireEvent.keyDown(window, { key: "Escape" });
      expect(onClose).not.toHaveBeenCalled();
    });
  });

  describe("DeployLiveModal boot check", () => {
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
        /Boot check/i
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
        within(reopened).getByLabelText(/Boot check/i)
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
        within(reopened).getByLabelText(/Boot check/i)
      ).not.toBeChecked();

      const restoreBtn = within(reopened).getByRole("button", { name: "Restore" });
      await waitFor(() => expect(restoreBtn).not.toBeDisabled());
      await user.click(restoreBtn);
      expect(onConfirm).toHaveBeenCalledWith(
        { preview_id: "0".repeat(64), choices: {} },
        otherCommit.id,
        false,
        { applyToLive: true, startAfterApply: false },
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
        within(dialog).getByLabelText(/Boot check/i)
      );
      const restoreBtn = within(dialog).getByRole("button", { name: "Restore" });
      await waitFor(() => expect(restoreBtn).not.toBeDisabled());
      await user.click(restoreBtn);

      expect(onConfirm).toHaveBeenCalledWith(
        { preview_id: "0".repeat(64), choices: {} },
        mockCommit.id,
        true,
        { applyToLive: true, startAfterApply: false },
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
      expect(dirtyPanel).toHaveTextContent("config/app.yml");

      // Both Commit & Merge and Merge Last Commit are offered when commits differ
      expect(screen.getByTestId("merge-last-commit-btn")).toHaveTextContent("Merge Last Commit");
      expect(screen.getByTestId("merge-save-and-continue-btn")).toHaveTextContent("Commit & Merge");

      // Click Commit & Merge to retry with on_dirty='commit'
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

    it("Save Changes & Merge works from the proactive dirty panel even when the committed preview is empty", async () => {
      const user = userEvent.setup();
      // Only uncommitted changes exist: neither branch head differs yet, so
      // the preview is empty and the plain Merge button is disabled. The
      // dirty-panel Save action must still save and merge.
      mockDiffCommits.mockResolvedValue({
        from_commit_id: "main",
        to_commit_id: "add_plugin",
        has_changes: false,
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: { added: [], modified: [], removed: [] },
      });
      mockGetLiveChanges.mockResolvedValue({
        changes: [{ path: "onx-jars.lock.json" }],
        auto_commit: null,
      });
      mockMergeServerCommits.mockResolvedValue({ commit_id: "dddd4444", warnings: [] });

      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onClose={vi.fn()}
        />,
      );

      const panel = await screen.findByTestId("merge-dirty-worktree-panel");
      expect(panel).toHaveTextContent("add_plugin");
      expect(screen.queryByTestId("merge-last-commit-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("merge-up-to-date-note")).not.toBeInTheDocument();
      expect(screen.getByTestId("merge-save-and-continue-btn")).toHaveTextContent("Commit & Merge");

      await user.click(screen.getByTestId("merge-save-and-continue-btn"));

      await waitFor(() => {
        expect(mockMergeServerCommits).toHaveBeenCalledWith(
          "srv-1",
          expect.objectContaining({
            target_branch_name: "main",
            source_branch_name: "add_plugin",
            on_dirty: "commit",
          }),
        );
      });
    });

    it("offers Save Changes & Retry Merge without discard when main itself is dirty", async () => {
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
      expect(dirtyPanel).toHaveTextContent("main");
      expect(screen.getByTestId("merge-save-target-btn")).toHaveTextContent("Commit & Merge");
      expect(screen.queryByTestId("merge-save-and-continue-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("merge-last-commit-btn")).not.toBeInTheDocument();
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

    it("shows an optional boot check action before merging into main", async () => {
      const user = userEvent.setup();
      const onBootCheckBranch = vi.fn();
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onBootCheckBranch={onBootCheckBranch}
          onClose={vi.fn()}
        />,
      );
      expect(screen.getByTestId("merge-boot-check-row")).toHaveTextContent(
        "check this branch boots cleanly",
      );
      await user.click(
        screen.getByRole("button", { name: "Boot check" }),
      );
      expect(onBootCheckBranch).toHaveBeenCalledWith("add_plugin");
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
        screen.queryByRole("button", { name: "Apply" }),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Apply & Restart Now" }),
      ).not.toBeInTheDocument();
    });

    it("offers Restart or Later when the server is running", async () => {
      const user = userEvent.setup();
      const onRestartMain = vi.fn();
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
          onRestartMain={onRestartMain}
          onClose={onClose}
        />,
      );
      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(
        await screen.findByText(/Changes merged to main\. Restart to sync them now\./),
      ).toBeInTheDocument();
      expect(mockDeleteServerBranch).not.toHaveBeenCalled();
      expect(screen.getByText(/add_plugin was kept/)).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(onRestartMain).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalled();
    });

    it("keeps Merge disabled while the preview loads and offers retry on failure", async () => {
      let rejectPreview: (err: Error) => void = () => undefined;
      mockDiffCommits.mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectPreview = reject;
          }),
      );
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="add_plugin"
          onClose={vi.fn()}
        />,
      );

      expect(await screen.findByTestId("merge-preview-loading")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeDisabled();

      rejectPreview(new Error("preview unavailable"));
      expect(await screen.findByTestId("merge-preview-error")).toHaveTextContent(
        "Could not load the change preview.",
      );
      expect(screen.getByRole("button", { name: "Retry Preview" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeDisabled();
    });

    it("keeps the completed merge summary intact after source deletion and refresh", async () => {
      const user = userEvent.setup();
      mockMergeServerCommits.mockResolvedValueOnce({
        commit_id: "cccc3333",
        warnings: [],
        live_sync: "pending",
        live_sync_reason: "Server is running; stop it before applying merged changes.",
      });
      const props = {
        isOpen: true,
        serverId: "srv-1",
        initialSourceBranch: "add_plugin",
        serverRunning: false,
        onDeployMain: vi.fn(),
        onSourceBranchDeleted: vi.fn(),
        onClose: vi.fn(),
      };
      const { rerender } = render(<MergeBranchModal {...props} branches={branches} />);

      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(await screen.findByText(/Merged/)).toBeInTheDocument();

      rerender(<MergeBranchModal {...props} branches={[branches[0]]} />);

      expect(screen.getByText(/Merged/)).toHaveTextContent("add_plugin");
      expect(screen.getByText(/Merged/)).toHaveTextContent("main");
      expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Apply" })).not.toBeInTheDocument();
    });

    it("waits for the branch list before defaulting the source branch", async () => {
      const props = {
        isOpen: true,
        serverId: "srv-1",
        onClose: vi.fn(),
      };
      const { rerender } = render(<MergeBranchModal {...props} branches={[]} />);

      const sourceSelect = screen.getByLabelText(/Source Branch/);
      expect(sourceSelect).toHaveValue("");

      rerender(<MergeBranchModal {...props} branches={branches} />);

      await waitFor(() => {
        expect(sourceSelect).toHaveValue("add_plugin");
      });
    });
  });

  describe("CommitTimeline & CreateBranchModal commit-pinned branching", () => {
    it("renders Branch Here (and never Test in Sandbox) and shows source commit context in CreateBranchModal", async () => {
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
      const createBtn = screen.getByRole("button", { name: "Branch Here" });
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

  describe("DeployLiveModal decluttered preview", () => {
    const previewWith = (entries: unknown[]) =>
      ({
        server_id: "srv-1",
        operation: "deploy",
        preview_id: "0".repeat(64),
        saved_sha: "savedsha1234567890",
        deployed_sha: null,
        deployed_lock_sha256: null,
        live_sha256: "livehash1234567890",
        entries,
      }) as never;

    it("surfaces conflicts first with bulk action and keeps hashes in collapsed details", async () => {
      const user = userEvent.setup();
      const onConfirm = vi.fn().mockResolvedValue(undefined);
      mockPreviewVersioningRefresh.mockResolvedValueOnce(
        previewWith([
          {
            path: "config/app.yml",
            classification: "B",
            saved_change: "modify",
            live_change: "modify",
            action: "conflict",
          },
          {
            path: "plugins/new.jar",
            classification: "A-JAR",
            saved_change: "add",
            live_change: "unchanged",
            action: "saved",
          },
          {
            path: "bukkit.yml",
            classification: "B",
            saved_change: "unchanged",
            live_change: "unchanged",
            action: "carry",
          },
        ]),
      );
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={null}
            mainHeadSha="savedsha1234567890"
            onConfirm={onConfirm}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const dialog = await screen.findByRole("dialog", { name: "Sync main to Live Server" });
      expect(screen.queryByText(/Safe Live Update Guarantees/)).not.toBeInTheDocument();
      expect(screen.getByText(/automatic backup protection.*Worlds and player data are preserved/)).toBeInTheDocument();

      const deployBtn = await screen.findByRole("button", { name: "Sync" });
      await waitFor(() => expect(deployBtn).toBeDisabled());
      expect(screen.getByText("0 of 1 resolved")).toBeInTheDocument();
      expect(screen.getByText(/does not change your selected Minecraft version/)).toBeInTheDocument();

      const details = dialog.querySelector("details");
      expect(details).not.toBeNull();
      expect(details).not.toHaveAttribute("open");
      expect(within(details as HTMLElement).getByText("Saved Git SHA")).toBeInTheDocument();
      expect(within(details as HTMLElement).getByText("Deployed Git SHA")).toBeInTheDocument();
      expect(within(details as HTMLElement).getByText(/bukkit\.yml/)).toBeInTheDocument();
      expect(within(dialog).getByText(/plugins\/new\.jar/)).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Use all saved settings from main" }));
      expect(screen.getByText("1 of 1 resolved")).toBeInTheDocument();
      await waitFor(() => expect(deployBtn).not.toBeDisabled());
      await user.click(deployBtn);
      expect(onConfirm).toHaveBeenCalledWith(
        { preview_id: "0".repeat(64), choices: { "config/app.yml": "saved" } },
        "savedsha1234567890",
        false,
        { applyToLive: true, startAfterApply: false },
      );
    });

    it("shows a clean one-click confirmation when there are no conflicts", async () => {
      mockPreviewVersioningRefresh.mockResolvedValueOnce(
        previewWith([
          {
            path: "banned-ips.json",
            classification: "C",
            saved_change: "unchanged",
            live_change: "unchanged",
            action: "carry",
          },
        ]),
      );
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={null}
            mainHeadSha="savedsha1234567890"
            onConfirm={vi.fn()}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      expect(await screen.findByText(/Ready to apply — no conflicts/)).toBeInTheDocument();
      const deployBtn = screen.getByRole("button", { name: "Sync" });
      await waitFor(() => expect(deployBtn).not.toBeDisabled());
    });

    it("does not block deploy while the server is running and defaults Restart on", async () => {
      const user = userEvent.setup();
      mockPreviewVersioningRefresh.mockResolvedValueOnce(previewWith([]));
      const onConfirm = vi.fn().mockResolvedValue(undefined);
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={null}
            mainHeadSha="savedsha1234567890"
            serverRunning
            onConfirm={onConfirm}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const dialog = await screen.findByRole("dialog", { name: "Sync main to Live Server" });
      expect(
        screen.queryByText("Stop the server first to apply changes."),
      ).not.toBeInTheDocument();
      const restart = within(dialog).getByLabelText("Restart");
      expect(restart).toBeChecked();
      const applyBtn = within(dialog).getByRole("button", { name: "Sync" });
      await waitFor(() => expect(applyBtn).not.toBeDisabled());
      await user.click(applyBtn);
      await waitFor(() =>
        expect(onConfirm).toHaveBeenCalledWith(
          { preview_id: "0".repeat(64), choices: {} },
          "savedsha1234567890",
          false,
          { applyToLive: true, startAfterApply: true },
        ),
      );
    });

    it("clean restore sends target only and reports Restart choice without a preview", async () => {
      const user = userEvent.setup();
      const onConfirm = vi.fn().mockResolvedValue(undefined);
      const onRestoreConfirm = vi.fn().mockResolvedValue(undefined);
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={qc}>
          <DeployLiveModal
            serverId="srv-1"
            isOpen
            targetCommit={mockCommit}
            serverRunning
            onRestoreConfirm={onRestoreConfirm}
            onConfirm={onConfirm}
            onClose={vi.fn()}
          />
        </QueryClientProvider>,
      );

      const dialog = screen.getByRole("dialog", {
        name: "Restore Snapshot to Live Server",
      });
      const restart = within(dialog).getByLabelText("Restart");
      expect(restart).not.toBeChecked();
      expect(within(dialog).queryByLabelText(/Boot check/i)).not.toBeInTheDocument();
      const restoreBtn = within(dialog).getByRole("button", { name: "Restore" });
      await waitFor(() => expect(restoreBtn).not.toBeDisabled());
      await user.click(restoreBtn);
      await waitFor(() =>
        expect(onRestoreConfirm).toHaveBeenCalledWith(mockCommit.id, {
          restart: false,
          start: false,
        }),
      );
      expect(onConfirm).not.toHaveBeenCalled();

      onRestoreConfirm.mockClear();
      await user.click(restart);
      expect(restart).toBeChecked();
      await user.click(restoreBtn);
      await waitFor(() =>
        expect(onRestoreConfirm).toHaveBeenCalledWith(mockCommit.id, {
          restart: true,
          start: false,
        }),
      );
      expect(onConfirm).not.toHaveBeenCalled();
    });
  });

  describe("MergeBranchModal delete-after-merge and up-to-date guard", () => {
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
        id: "b-test",
        server_id: "srv-1",
        name: "test",
        head_commit_id: "bbbb2222",
        created_at: "2026-12-02T00:00:00Z",
        status: "active",
        is_protected: false,
      },
    ];

    it("automatically uses the source branch setup without showing setup-choice cards", async () => {
      const user = userEvent.setup();
      const target = { branch: "main", sha: "a".repeat(40), loader: "purpur", loader_version: "2329", minecraft_version: "1.21.1", plugins_count: 4 };
      const source = { branch: "test", sha: "b".repeat(40), loader: "purpur", loader_version: "2568", minecraft_version: "1.21.11", plugins_count: 9, added_plugins_sample: ["TAB"] };
      mockDiffCommits.mockResolvedValueOnce({ has_changes: true, requires_environment_choice: true,
        target_summary: target, source_summary: source, online_mode_disabled_warning: true });
      mockMergeServerCommits.mockResolvedValueOnce({ live_sync: "syncing", operation_id: "apply" });
      render(<MergeBranchModal isOpen serverId="srv-1" branches={branches} initialSourceBranch="test" onClose={vi.fn()} />);
      const mergeBtn = await screen.findByRole("button", { name: "Merge Branch" });
      await waitFor(() => expect(mergeBtn).not.toBeDisabled());
      expect(screen.queryByText("Which server setup should main use?")).not.toBeInTheDocument();
      await user.click(mergeBtn);
      expect(mockMergeServerCommits).toHaveBeenCalledWith("srv-1", expect.objectContaining({
        environment_choice: "source", expected_source_sha: source.sha, expected_target_sha: target.sha,
      }));
      expect(await screen.findByText(/Applying changes to your server/)).toBeInTheDocument();
      expect(mockDeleteServerBranch).not.toHaveBeenCalled();
    });

    it("automatically retries with source setup when ENVIRONMENT_CHOICE_REQUIRED is returned", async () => {
      const user = userEvent.setup();
      const summary = { loader: "purpur", minecraft_version: "1.21.1", loader_version: "2329", plugins_count: 4 };
      mockMergeServerCommits
        .mockRejectedValueOnce({ code: "ENVIRONMENT_CHOICE_REQUIRED", detail: {
          target: { ...summary, branch: "main", sha: "a" }, source: { ...summary, branch: "test", sha: "b", loader_version: "2330" },
        } })
        .mockResolvedValueOnce({ live_sync: "syncing", operation_id: "apply" });
      render(<MergeBranchModal isOpen serverId="srv-1" branches={branches} initialSourceBranch="test" onClose={vi.fn()} />);
      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      await waitFor(() => {
        expect(mockMergeServerCommits).toHaveBeenNthCalledWith(2, "srv-1", expect.objectContaining({
          environment_choice: "source", expected_target_sha: "a", expected_source_sha: "b",
        }));
      });
      expect(await screen.findByText(/Applying changes to your server/)).toBeInTheDocument();
    });

    it("merges the last commit via on_dirty=ignore without deleting the dirty source branch", async () => {
      const user = userEvent.setup();
      mockGetLiveChanges.mockResolvedValueOnce({
        changes: [{ path: "server.properties" }],
        auto_commit: null,
      });
      mockMergeServerCommits.mockResolvedValueOnce({ commit_id: "eeee5555", live_sync: "applied", warnings: [] });
      render(<MergeBranchModal isOpen serverId="srv-1" branches={branches} initialSourceBranch="test" onClose={vi.fn()} />);
      const lastCommitBtn = await screen.findByTestId("merge-last-commit-btn");
      await user.click(lastCommitBtn);
      await waitFor(() => {
        expect(mockMergeServerCommits).toHaveBeenCalledWith("srv-1", expect.objectContaining({
          target_branch_name: "main",
          source_branch_name: "test",
          on_dirty: "ignore",
        }));
      });
      expect(mockDeleteServerBranch).not.toHaveBeenCalled();
    });

    it("checks delete-after-merge by default for main and deletes after a clean merge", async () => {
      const user = userEvent.setup();
      const onSourceBranchDeleted = vi.fn();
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
          initialSourceBranch="test"
          onSourceBranchDeleted={onSourceBranchDeleted}
          onClose={vi.fn()}
        />,
      );

      const checkbox = screen.getByLabelText("Delete branch 'test' after merging");
      expect(checkbox).toBeChecked();

      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      await waitFor(() => {
        expect(mockDeleteServerBranch).toHaveBeenCalledWith("srv-1", "test");
      });
      expect(onSourceBranchDeleted).toHaveBeenCalledWith("test");
    });

    it("does not delete the source branch when the checkbox is unchecked", async () => {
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
          initialSourceBranch="test"
          onClose={vi.fn()}
        />,
      );

      await user.click(screen.getByLabelText("Delete branch 'test' after merging"));
      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(
        await screen.findByText(/These changes are now live on your server/),
      ).toBeInTheDocument();
      expect(mockDeleteServerBranch).not.toHaveBeenCalled();
    });

    it("shows a non-fatal notice when deleting the merged branch fails", async () => {
      const user = userEvent.setup();
      mockMergeServerCommits.mockResolvedValueOnce({
        commit_id: "cccc3333",
        warnings: [],
        live_sync: "applied",
      });
      mockDeleteServerBranch.mockRejectedValueOnce(new Error("branch in use"));
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="test"
          onClose={vi.fn()}
        />,
      );

      await user.click(screen.getByRole("button", { name: "Merge Branch" }));
      expect(await screen.findByText(/could not be deleted automatically/)).toBeInTheDocument();
      expect(
        screen.getByText(/These changes are now live on your server/),
      ).toBeInTheDocument();
    });

    it("keeps merge enabled and shows the version transition when only the core version changed", async () => {
      mockDiffCommits.mockResolvedValueOnce({
        from_commit_id: "main",
        to_commit_id: "test",
        has_changes: true,
        version_changed: true,
        core_jar_changed: true,
        source_version: "Purpur 1.21.4",
        target_version: "Purpur 1.21.11",
        runtime_changes: "Purpur 1.21.4 → Purpur 1.21.11",
        plugins_mods_changed: 0,
        config_files_changed: 0,
        settings_changed: false,
        settings_changed_count: 0,
        commits_ahead: 1,
        server_type: null,
        minecraft_version: { from: "1.21.4", to: "1.21.11" },
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: { added: [], modified: [], removed: [] },
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="test"
          onClose={vi.fn()}
        />,
      );

      expect(
        await screen.findByText(/Version: Purpur 1\.21\.4 → Purpur 1\.21\.11/),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("merge-up-to-date-note")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeEnabled();
    });

    it("keeps merge enabled when lockfile plugins or panel settings differ", async () => {
      mockDiffCommits.mockResolvedValueOnce({
        from_commit_id: "main",
        to_commit_id: "test",
        has_changes: true,
        version_changed: false,
        plugins_mods_changed: 2,
        config_files_changed: 0,
        settings_changed: true,
        settings_changed_count: 1,
        commits_ahead: 2,
        server_type: null,
        minecraft_version: null,
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: {
          added: ["plugins/NewPlugin.jar"],
          modified: ["plugins/Essentials.jar"],
          removed: [],
        },
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="test"
          onClose={vi.fn()}
        />,
      );

      expect(await screen.findByText(/settings changed/)).toBeInTheDocument();
      expect(screen.queryByTestId("merge-up-to-date-note")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeEnabled();
    });

    it("only disables merge when the branches are truly identical", async () => {
      mockDiffCommits.mockResolvedValueOnce({
        from_commit_id: "main",
        to_commit_id: "test",
        has_changes: false,
        version_changed: false,
        core_jar_changed: false,
        plugins_mods_changed: 0,
        config_files_changed: 0,
        settings_changed: false,
        settings_changed_count: 0,
        commits_ahead: 0,
        server_type: null,
        minecraft_version: null,
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: { added: [], modified: [], removed: [] },
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="test"
          onClose={vi.fn()}
        />,
      );

      expect(
        await screen.findByText(
          "This branch has no unmerged changes relative to main.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeDisabled();
    });

    it("offers Restart when the source is already merged but live main is behind", async () => {
      const user = userEvent.setup();
      const onRestartMain = vi.fn();
      const onClose = vi.fn();
      mockDiffCommits.mockResolvedValueOnce({
        from_commit_id: "main",
        to_commit_id: "test",
        has_changes: false,
        version_changed: false,
        core_jar_changed: false,
        plugins_mods_changed: 0,
        config_files_changed: 0,
        settings_changed: false,
        settings_changed_count: 0,
        commits_ahead: 0,
        server_type: null,
        minecraft_version: null,
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: { added: [], modified: [], removed: [] },
      });
      const versionedBranches: ServerBranch[] = [
        {
          ...branches[0],
          minecraft_version: "1.21.4",
          server_type: "purpur",
        },
        {
          ...branches[1],
          minecraft_version: "1.21.11",
          server_type: "purpur",
        },
      ];
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={versionedBranches}
          initialSourceBranch="test"
          serverRunning
          onRestartMain={onRestartMain}
          onClose={onClose}
        />,
      );

      expect(
        await screen.findByText(/is already merged into main/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/live main server is still on Purpur 1\.21\.4/),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeDisabled();

      await user.click(screen.getByRole("button", { name: "Restart" }));
      expect(onRestartMain).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it("disables merge and hides test-boot when the branch has no unmerged changes", async () => {
      const user = userEvent.setup();
      const onClose = vi.fn();
      mockDiffCommits.mockResolvedValueOnce({
        from_commit_id: "main",
        to_commit_id: "test",
        has_changes: false,
        configs: { added: {}, modified: {}, removed: {} },
        env_vars: {},
        mods: { added: [], modified: [], removed: [] },
      });
      render(
        <MergeBranchModal
          isOpen={true}
          serverId="srv-1"
          branches={branches}
          initialSourceBranch="test"
          onBootCheckBranch={vi.fn()}
          onClose={onClose}
        />,
      );

      expect(
        await screen.findByText(
          "This branch has no unmerged changes relative to main.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("merge-boot-check-row")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Merge Branch" })).toBeDisabled();

      await user.click(screen.getByRole("button", { name: "Delete branch 'test'" }));
      await waitFor(() => {
        expect(mockDeleteServerBranch).toHaveBeenCalledWith("srv-1", "test");
      });
      expect(onClose).toHaveBeenCalled();
    });
  });
});
